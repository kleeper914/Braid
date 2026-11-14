"""MCP 服务器的信任记录：外部进程不受沙箱保护，首次连接要人点头。

沙箱保护的是 ``bash`` 启动的命令。MCP 服务器不走那条路：它由
:class:`~braid_coding_agent.mcp.runtime.McpRuntime` 直接 ``create_subprocess_exec``，
既不在 Seatbelt/bwrap 里，也不受权限引擎管辖（权限判定发生在**工具调用**上，
而服务器进程从启动那一刻起就在跑）。所以「它能不能被启动」必须在连接之前问一次。

## 记录什么

记的是 ``command`` 与 ``args`` 的指纹，不是服务器名。改一个参数就等于换了一个程序
——``npx foo`` 与 ``npx foo --allow-write-everything`` 不是同一件事，名字相同也不该
沿用上次的信任。

```json
{"servers": {"filesystem": {"fingerprint": "…", "trusted_at": "2026-11-14T12:00:00+08:00"}}}
```

文件在 ``~/.braid/agent/mcp_trust.json``。删掉一项就等于要求重新确认；用户不需要
记文件名，``--trust-mcp`` 与交互确认都会写它。

## 非交互通道的失败关闭

``-p``/``--mode json`` 没有终端可以问。此时未受信任的服务器**不连接**，stderr 留一行
说明。想在没有终端的环境里用 MCP，就显式加 ``--trust-mcp``（或在该条目上写
``"trusted": true``）：这句显式的话就是确认。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from braid_ai.types import JsonValue
from braid_coding_agent.mcp.config import McpServerConfig

#: 信任记录文件名（相对 ``~/.braid/agent``）。
TRUST_FILE_NAME = "mcp_trust.json"


@dataclass(slots=True, frozen=True)
class TrustRecord:
    """一个已信任服务器的指纹与时间。时间只用于排查，不参与判定。"""

    fingerprint: str
    trusted_at: str

    def to_json(self) -> dict[str, JsonValue]:
        return {"fingerprint": self.fingerprint, "trusted_at": self.trusted_at}


def server_fingerprint(server: McpServerConfig) -> str:
    """命令与参数的指纹。加入 ``cwd``：同一个命令在另一个目录下是另一个程序。"""
    payload = "\0".join((server.command, *server.args, server.cwd or ""))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load_trust(agent_dir: Path) -> dict[str, TrustRecord]:
    """读信任表。文件不存在、读坏或结构不对都返回空表：宁可多问一次，不要误信。"""
    path = agent_dir / TRUST_FILE_NAME
    if not path.is_file():
        return {}
    try:
        payload: JsonValue = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    raw_servers = payload.get("servers")
    if not isinstance(raw_servers, dict):
        return {}
    records: dict[str, TrustRecord] = {}
    for name, entry in raw_servers.items():
        if not isinstance(entry, dict):
            continue
        fingerprint = entry.get("fingerprint")
        trusted_at = entry.get("trusted_at")
        if isinstance(fingerprint, str) and fingerprint:
            records[str(name)] = TrustRecord(
                fingerprint=fingerprint,
                trusted_at=trusted_at if isinstance(trusted_at, str) else "",
            )
    return records


def save_trust(agent_dir: Path, records: dict[str, TrustRecord]) -> None:
    """写回信任表。目录不存在就建；写不出去不抛异常——记不住信任只会导致再问一次。"""
    path = agent_dir / TRUST_FILE_NAME
    payload = {"servers": {name: record.to_json() for name, record in records.items()}}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    except OSError:
        return


def is_trusted(records: dict[str, TrustRecord], server: McpServerConfig) -> bool:
    """名字对上且指纹一致才算信任。"""
    record = records.get(server.name)
    return record is not None and record.fingerprint == server_fingerprint(server)


def remember(records: dict[str, TrustRecord], server: McpServerConfig) -> TrustRecord:
    """把一个服务器记为已信任，返回新记录（调用方负责保存）。"""
    record = TrustRecord(
        fingerprint=server_fingerprint(server),
        trusted_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    records[server.name] = record
    return record


def risk_notice(server: McpServerConfig) -> str:
    """连接前的风险说明。写清「不受沙箱保护」与将要执行的确切命令。"""
    argv = " ".join((server.command, *server.args))
    return (
        f"MCP 服务器 {server.name} 是一个外部进程（{argv}），"
        "它不经过操作系统沙箱，也不受本会话的权限规则约束。"
    )


__all__ = [
    "TRUST_FILE_NAME",
    "TrustRecord",
    "is_trusted",
    "load_trust",
    "remember",
    "risk_notice",
    "save_trust",
    "server_fingerprint",
]
