"""主机与地址分类：哪些目标属于「本机」或「内网」。

两处用到它，判定标准必须一致：

- MCP 远程地址：``http://`` 只允许连回环地址，公网服务器必须用 ``https``——
  Bearer 令牌在明文连接上等于公开的。
- ``webfetch``：默认拒绝回环与私有网段，避免模型被网页内容诱导去读云元数据服务
  （``169.254.169.254``）或局域网管理口。

## 边界写清楚

这里只判定**字面量**：IP 字面量、``localhost`` 与 ``.localhost`` 变体。域名指向
私有地址（DNS rebinding）不在判定范围内——那需要解析后比对，而解析结果可以在
下一次连接时变。这一层是「降低误伤」的防线，真正的边界是权限规则与用户批准。
"""

from __future__ import annotations

import ipaddress

#: 明确属于本机的主机名。
LOOPBACK_NAMES = frozenset({"localhost"})


def normalize_host(host: str) -> str:
    """域名归一：去空白、转小写、去尾点、去 IPv6 方括号。

    大小写与尾点是纯书写差异（``Example.COM.`` 与 ``example.com`` 是同一台主机），
    不归一就会让一条规则在第一行命中、在第二行跳过。
    """
    value = host.strip().lower()
    if value.startswith("[") and "]" in value:
        return value[1 : value.index("]")]
    return value.rstrip(".")


def is_loopback(host: str) -> bool:
    """``localhost``、``*.localhost`` 与回环 IP 字面量。"""
    normalized = normalize_host(host)
    if not normalized:
        return False
    if normalized in LOOPBACK_NAMES or normalized.endswith(".localhost"):
        return True
    address = _parse_ip(normalized)
    return address is not None and address.is_loopback


def is_private_host(host: str) -> bool:
    """回环、私有、链路本地、保留地址与单标签主机名。

    单标签主机名（``nas``、``router``）通常靠内网 DNS 或 hosts 解析，把它们当成
    公网主机等于给 SSRF 留一个口子。
    """
    normalized = normalize_host(host)
    if not normalized:
        return True
    if is_loopback(normalized):
        return True
    address = _parse_ip(normalized)
    if address is not None:
        return not address.is_global
    return "." not in normalized


def is_link_local(host: str) -> bool:
    """链路本地地址。云环境的元数据服务（``169.254.169.254``）就在这一段。"""
    address = _parse_ip(normalize_host(host))
    return address is not None and address.is_link_local


def is_ip_literal(host: str) -> bool:
    return _parse_ip(normalize_host(host)) is not None


def _parse_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


__all__ = ["LOOPBACK_NAMES", "is_ip_literal", "is_link_local", "is_loopback", "is_private_host"]
