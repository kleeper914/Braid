"""``webfetch`` 的目标校验：只允许 http/https 的公网地址。

四类拒绝，都在发出请求**之前**判定：

1. 协议不是 ``http``/``https``（``file://`` 能读本机文件，``gopher://`` 能打内网端口）；
2. URL 里内嵌用户名密码（会被当成 Basic 认证发出去，且日志里很难发现）；
3. 主机为空或不是合法主机名；
4. 回环、私有与单标签主机名——除非配置显式打开了 ``allow_private_hosts``。
   链路本地地址（``169.254.0.0/16``）**不**受那个开关影响，永远拒绝：它是云环境
   元数据服务的位置，读到的就是实例凭证。

## 重定向要单独校验

``httpx`` 的 ``follow_redirects=True`` 会带着同一个客户端一路跟下去，中间每一跳的
主机都不会再过一遍这里的判定。因此抓取工具自己处理重定向：每次拿到 ``Location``
都重新调用 :func:`parse_target`，跳数上限 5。允许列表里的主机跳到云元数据地址，
正是这类攻击的常见形状。
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from braid_coding_agent.netsafe import is_link_local, is_private_host

#: 只允许这两种协议。
ALLOWED_SCHEMES = frozenset({"http", "https"})
#: 一次抓取最多跟随几次重定向。
MAX_REDIRECTS = 5


class WebUrlError(ValueError):
    """目标地址不允许抓取。消息会直接进工具结果。"""


@dataclass(slots=True, frozen=True)
class FetchTarget:
    """一个通过校验的抓取目标。"""

    url: str
    host: str
    scheme: str


def parse_target(raw: str, *, allow_private_hosts: bool) -> FetchTarget:
    """校验并归一化一个目标地址。

    :raises WebUrlError: 协议、凭证、主机任一不合法。
    """
    text = raw.strip()
    if not text:
        raise WebUrlError("URL 为空")
    parsed = urlsplit(text)
    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise WebUrlError(f"只支持 http/https，收到 {scheme or '空'} 协议")
    if parsed.username is not None or parsed.password is not None:
        raise WebUrlError("URL 不能内嵌用户名与密码")
    host = parsed.hostname
    if not host:
        raise WebUrlError("URL 缺少主机名")
    if is_link_local(host):
        # 链路本地是云元数据服务的地址段（169.254.169.254）。这个开关不放开它：
        # 打开 allow_private_hosts 是为了抓本机文档站，不是为了读实例凭证。
        raise WebUrlError(f"拒绝访问 {host}：链路本地地址不允许抓取")
    if not allow_private_hosts and is_private_host(host):
        raise WebUrlError(
            f"拒绝访问 {host}：它是本机或私有网段地址。"
            "需要抓取内网地址时在配置 [web] 里设 allow_private_hosts = true"
        )
    return FetchTarget(url=text, host=host, scheme=scheme)


def resolve_redirect(current: str, location: str) -> str:
    """把 ``Location`` 解析成绝对地址（相对跳转要拼上一个 URL）。"""
    from urllib.parse import urljoin

    return urljoin(current, location)


__all__ = [
    "ALLOWED_SCHEMES",
    "MAX_REDIRECTS",
    "FetchTarget",
    "WebUrlError",
    "parse_target",
    "resolve_redirect",
]
